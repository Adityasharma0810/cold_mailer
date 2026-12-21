# ColdPilot for Windows x64

[Download the Windows installer](https://github.com/Adityasharma0810/cold_mailer/releases/latest/download/ColdPilot-Setup-x64.exe) or [view releases and checksums](https://github.com/Adityasharma0810/cold_mailer/releases).

Run ColdPilot-Setup-x64.exe and choose a new empty folder you can write to. Allow at least 3 GB for the application, plus space for each model and your mailbox. The unsigned installer defaults to portable mode. Leave all shortcuts unchecked to keep it portable. For a normal installation, select any combination of Start menu, desktop and run at login. Settings lists the shortcut paths created by the installer. Open ColdPilot.exe in that folder to start again. Closing the main window keeps the app running. Use Quit in the tray before moving, backing up, or removing the installation. Windows must stay awake for monitoring.

## First run

1. Choose a passphrase of at least eight characters. Save it separately. Credentials and OAuth tokens are encrypted. The mail database, documents and logs are ordinary files. Protect the entire folder. Remember uses Windows DPAPI on this PC.
2. Leave Dry run enabled. Review Settings for sending limits, countries, quiet hours and cloud writing. Automatic discovery is off initially. The kill switch stops outbound mail. Dry run still allows inbox checks, downloads and configured API calls.
3. Open Models & voice. CUDA and CPU llama-server builds are included. Download a model and assign it to each slot. Qwen3.5 4B is configured for both slots by default. Use the smaller tiers for triage if memory is tight. An existing GGUF can also be imported. Search results come from Hugging Face and can include community variants. Check the source and license before use.
4. In Models & voice, download Kokoro for speech output or Piper for a smaller fallback. Speak starts a recording and Stop finishes it. The selected recognizer downloads its model on first use. Choose faster-whisper, Moonshine Tiny English or Parakeet TDT v2. The model size field applies to faster-whisper. Press Ctrl+Alt+Space to focus the widget. Hold the shortcut to record until Space is released, or tap it to toggle recording. The first download can take several minutes.
5. Add your persona, sender identity, supporting facts and any attachments. Use Leads to discover or add companies, then find contacts. Add reviewed leads to a campaign and generate drafts. Save edits before approving. Only enable live sending when you are ready to deliver approved messages. Verify opt-outs and suppression before activation.

## JARVIS reply alerts

The widget displays a rotating amber sphere built from six layers of 3D light trails. Its tilt, direction and speed vary continuously. Click the sphere to switch between large and compact views. The minus button collapses the widget to a spinning orb. Click it to reopen the widget. During an announcement the light trails brighten and spin faster.

Open the widget and press **Preview** to hear the British English voice. The speaker button mutes or enables automatic reply announcements. New installations start with voice on. Existing settings are preserved. Control the volume in Models & voice and set quiet hours in Settings.

When the app is running and unlocked, JARVIS announces new human replies to messages sent from the same account in ColdPilot. This also works with the widget collapsed or hidden. Replies that arrive together share one announcement. Open **Latest reply** to read the conversation. Mail arrives on the next mailbox check. Quiet hours silence even VIP announcements. Already read messages, old mail on initial sync, automated responses and unrelated inbox alerts stay silent.

The two bundled clips were generated locally with Kokoro using a blend of its British English voices. No voice download is required for notifications. They never read the sender or email contents aloud. The microphone button still supports spoken assistant conversations when speech models are installed.

## Reviewing email

Approval queues a message for delivery. Cancel delivery before editing an approved draft. Saving changes clears approval. Initial messages include persona files by default. Replies and follow-ups start without files. Check the recipient, message, files and warnings before approving. The Rejected tab lets you edit and recheck drafts.

Automatic replies are off by default. Settings lets you enable interested, question and meeting request categories individually. Automatic replies require a matching sender, a current classification with confidence of at least 75%, and no attachments. The app checks sensitive wording in both directions and rechecks the latest message at dispatch. Language filters and model classifications can miss intent. Leave automatic replies off for mail that requires human judgment.

## Accounts and integrations

- For Gmail, use **Accounts → Connect Gmail → Google sign-in**. Configure [Google Auth Platform](https://developers.google.com/workspace/guides/configure-oauth-consent) for the same project as your OAuth client. For an external project in testing, add your exact address under Audience → Test users. IMAP and SMTP use the full mail scope `https://mail.google.com/`. A web client must register `http://127.0.0.1:17850/api/oauth/gmail/callback` exactly. Google opens this address after consent. Start from **Continue to Google** and keep ColdPilot open.
- If Google blocks sign-in, review the client and audience with the project owner. For personal Gmail accounts where Google offers [App passwords](https://support.google.com/accounts/answer/185833), the **App password** tab accepts a dedicated 16-character code created with 2-Step Verification. Never enter your regular Google password. ColdPilot checks both logins before saving the code to your encrypted vault. No test email is sent. Revoke the app password in your Google Account when you stop using it.
- For other providers, use the IMAP and SMTP servers, ports and app password supplied by the provider. The SMTP SSL checkbox selects implicit TLS. Use the account connection test.
- For writing, add Groq or Gemini keys from a free-tier project in Accounts, then refresh available models. Keep billing disabled at the provider. Model discovery and local quota counters cannot verify your billing plan. Local only disables cloud writing.
- For Telegram, create a bot with BotFather and start a chat with it. Save its token under encrypted credentials and its chat ID under Notifications. For ntfy, subscribe to a long random topic in the mobile app and enter that topic under Notifications. Enable only the desired channels. These services receive alert content. Treat the ntfy topic as a secret.
- For privacy checks, start an audit in Settings, exercise downloads and model switching, then check for leaks. The snapshot compares profile files and Run keys. Other applications may change them concurrently. Check the scanned paths and errors before interpreting results.

## Source build

The Windows installer workflow supports manual builds from Actions. Pushing a new version tag such as `v1.0.1` builds the app, tests the installed backend and publishes the installer with SHA256SUMS.txt.

Use Windows x64, Python 3.12 and Node with npm. In PowerShell at the repository root run the following.

~~~powershell
./setup.ps1
. ./env.ps1
python -m pytest backend -q
./freeze.ps1
./package.ps1
~~~

The installer is written to release/ColdPilot-Setup-x64.exe. The standalone electron-builder staging directory omits the backend and runtime until NSIS assembles the installer. For development run npm run ui and ./ui-test.ps1 after freezing. The UI test uses a separate sample database under .cache. The public build starts with empty tables.

## Scope of this build

Electron and React host the FastAPI sidecar. To uninstall, note the optional shortcut paths in Settings, quit, preserve your data, then remove those shortcuts and the application folder. There is no registry-based uninstaller. Cloud, OAuth, speech downloads and external discovery depend on provider access and model availability. The simulated profile test does not certify that a real Windows session makes zero writes outside the folder. Original messages, backups, earlier exports and logs should be reviewed separately when erasing personal information.


