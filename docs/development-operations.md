# Local development operations

## SpecSync signed-in local pilot

Run the pilot from PowerShell 7 on the SpecSync development PC. Build the frontend in its directory with npm run build, then run infrastructure/Start-EnterprisePilot.ps1 from the project root. The launcher uses a dedicated PostgreSQL database and original-file directory, signed-in mode and loopback ports. Open [the SpecSync pilot](http://127.0.0.1:5188). Run the same script with -ShowLogin in your private terminal to view the initial Owner sign-in. The password is stored using Windows user encryption.

In **Team**, the Owner can create one-time links for an employee or manager. The recipient opens the link on this PC, sets a password and signs in. This pilot binds to loopback. Use the normal Import workspace to test upload and review. When the project WSL Tesseract installation is available, the pilot uses it for English and Simplified Chinese OCR. The launcher starts with hosted models disabled.

### Communications pilot

1. Sign in as Owner and open **Communications → Simulate customer message**. Create a mock channel and a test customer on the first run.
2. Enter a synthetic inquiry and a catalog search term. Use the exact name of an active catalog product or a verified supplier style code to test matching. Select mock suppliers where you intend to rehearse parallel follow-up. Supplier contact is subject to that connection's consent settings.
3. Save and start sourcing. The message, wish and linked LangGraph task are committed together. Opening the conversation again shows the same task. Use **Open in Agent workshop** to inspect its execution.
4. The task records one simulated receipt confirmation, searches the company catalog and prepares a customer reply draft. An Owner reviews the draft. A catalog match indicates a candidate that still needs verification. The draft does not state unverified prices, stock or delivery dates.

If the request is ambiguous, choose **Hold for manual review** to save it without starting sourcing or recording an acknowledgement. The Owner can confirm the catalog search term from the conversation and start sourcing when ready.

Mock-channel messages stay local. Provider-message replay returns the existing receipt and task. The separate Gmail pilot has an explicit mailbox authorization step and imports labeled messages and follow-ups from tracked conversations into an Owner-private inbox. WhatsApp is available as parser fixtures. External delivery is pending.

#### Connect a Gmail test mailbox

1. In a Google Cloud test project, enable the Gmail API and configure Google Auth Platform. For a personal Gmail account, use External testing and add your own account as a test user. In **Clients**, create a **Desktop app** client and download its JSON to a private local directory. [Google setup](https://developers.google.com/workspace/gmail/api/quickstart/python) [Consent configuration](https://developers.google.com/workspace/guides/configure-oauth-consent)
2. On the Windows pilot computer, run the command below. Use the Windows account that starts the signed-in pilot. Choose the test mailbox and authorize it in the system browser. The authorization is stored with Windows user encryption in the pilot's private `.local` directory. The browser displays Google's `gmail.readonly` permission for the account. The label authorizes the first incoming message in a conversation. [Desktop authorization](https://developers.google.com/identity/protocols/oauth2/native-app) [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes)

   ```powershell
   & '.\infrastructure\Connect-GmailPilot.ps1' -ClientFile 'C:\path\to\desktop-client.json'
   ```

3. In Gmail, create the exact user label `SpecSync-Pilot` and apply it to the first test **incoming email** in a new conversation. Use a short plain-text inquiry about a known catalog item. In the local application, sign in as the initial pilot Owner and open **Communications**. The running pilot worker checks for new mail every 30 seconds between polls. **Sync Gmail** makes an immediate check. Existing messages are deduplicated. Replies from the original sender in the tracked conversation are eligible after the original message, even if Gmail did not label the reply. [Gmail thread labels](https://developers.google.com/workspace/gmail/api/guides/labels#manage-labels-on-threads-and-messages)
4. Straightforward garment and style-code inquiries can start Agent sourcing automatically. For an image-only request, expand the attachment, choose **View reference image**, and confirm a public product description with **Find products with Agent**. The service verifies the message is still in pilot scope and returns a bounded private preview. Only the initial pilot Owner can see Gmail content. The Gmail permission supports reading and local reply review.

To disconnect and revoke the saved grant, run the script with `-Disconnect`. Previously imported local records remain. An External consent screen in Testing can issue a seven-day grant for Gmail access. Run the same authorization command again if it expires. [Google token expiry](https://developers.google.com/identity/protocols/oauth2)

#### Research public products and confirm a budget

For a Gmail inquiry, enter a short public product description in **Public sourcing**. The operator can verify product pages independently and record source links and observed prices. Save the first round to produce a draft asking for a maximum unit price, currency, quantity and brand preference. Once a customer provides a budget, record it on the same inquiry. The next draft uses comparable reference prices in the confirmed currency. Review those references against color, size, quantity and delivery location before making a quote. Gmail remains read-only for both rounds.

For in-app search previews, set `SPECSYNC_BRAVE_SEARCH_KEY` in the private API process environment before starting the pilot. The search API receives the confirmed product description only. The preview stays in the active session. Record supplier page evidence independently for later comparison. [Brave Search API](https://api-dashboard.search.brave.com/api-reference/web/search/get) [Brave terms](https://api-dashboard.search.brave.com/terms-of-service)

#### Run Agent web search

Start the Windows pilot with `infrastructure/Start-EnterprisePilot.ps1 -EnablePublicAgentSearch` to enable the dedicated public research model. The launcher uses the saved Windows-encrypted OverseasOpenAI credential. It passes that credential to the API and worker only. The public research capability accepts the product description explicitly confirmed in Communications. Gmail attachments and message bodies stay in the pilot.

Open the linked workshop task to inspect execution. The worker checks active products and verified style codes in the authorized company's catalog first. Without an exact catalog match, the graph hands off to the hosted web search and then drafts a reply with candidate names and source links. It can ask for missing budget, currency, or purchase details in the same reply. The same inquiry can retain multiple rounds. Review the cited listings and their terms before using them as a quote. Gmail authorization remains read-only and replies stay in local review.

#### Authorizing the first external channel

- Start with a dedicated Google Workspace test mailbox. Authorize the Gmail API with the account owner and scope review appropriate to the organization. `gmail.readonly` is a restricted scope. Limit pilot sync to an approved label and explicit test correspondents. Add `gmail.send` only when approved sending is in scope. An incremental Gmail watch uses Cloud Pub/Sub and must be renewed before expiry. [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes) [Gmail push](https://developers.google.com/workspace/gmail/api/guides/push)
- For WhatsApp, use an authorized WhatsApp Business test account and number. Connect a reachable HTTPS webhook, verify its subscription and validate the signed raw body before recording messages. The operator must configure approved test recipients and the applicable reply and template rules. [WhatsApp Business Platform](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview/) [Meta webhook setup](https://developers.facebook.com/docs/graph-api/webhooks/getting-started/)

Before external sending is enabled, add a durable outbound queue with current tenant and recipient authorization checks. A retry must reconcile an uncertain provider response before it can send again. Begin with a fixed receipt confirmation to approved test correspondents. Keep sourcing replies with prices, quantities available or promised dates in the Owner review workflow. Keep provider credentials in the operator's secret store and out of request logs and the repository.

## Start the local Compose stack

Run from the repository root with Docker Engine or Docker Desktop and the Compose plugin. Supply the application and database credentials listed in the [README](../README.md#docker-compose) through the local process environment.

```powershell
docker compose up -d --build --wait
docker compose ps -a
Invoke-RestMethod 'http://127.0.0.1:8000/healthz'
```

The migration container should exit with code 0. PostgreSQL and the API should be healthy. `docker compose stop` stops the services and retains their data.

## Capture and restore PostgreSQL and originals

Use the project Python environment and `pg_dump` and `pg_restore` compatible with the source PostgreSQL server. Stop or isolate the API, worker, upload and cleanup jobs, migrations and any other writers for the selected database and originals tree. The backup helper uses a single PostgreSQL snapshot and copies the accepted originals registered in that snapshot. The manifest records table counts, the Alembic revision, the dump checksum and the SHA-256 and byte length of each original.

Set `DATABASE_URL` and `SPECSYNC_STORAGE_DIR` to the source. Run capture with a new bundle directory.

```powershell
$bundle = Join-Path '.local\backups' ([DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ'))
uv run --locked python infrastructure/backup.py capture $bundle --objects $env:SPECSYNC_STORAGE_DIR --quiescent
```

Provision a separate, empty PostgreSQL database and a role that owns it. Keep target services stopped and supply a new storage path. Enter the target database URL privately and restore using the trusted bundle.

```powershell
$env:DATABASE_URL = Read-Host 'Restore target database URL' -MaskInput
$restoreObjects = Join-Path "$bundle-restored" 'objects'
uv run --locked python infrastructure/backup.py restore $bundle --objects $restoreObjects --quiescent
```

The helper checks the dump and originals before database import, restores inside a PostgreSQL transaction, and compares restored row counts, migrations and registered original checksums to the manifest. The restore refuses existing storage directories and nonempty databases. Provision application credentials and signing secrets separately. A failed restore leaves its disposable destination available for inspection. Keep the target services stopped until verification succeeds. The target starts at the Alembic revision recorded in the bundle. When the installed application expects a newer schema, run the forward migrations against the verified restore before starting the API or worker.

```powershell
$env:SPECSYNC_STORAGE_DIR = $restoreObjects
uv run --locked alembic current
uv run --locked alembic upgrade head
```

The rehearsal restored a synthetic PostgreSQL 17.11 database into a second empty database. All 26 table counts and both original files matched, including two published products, three product revisions and 18 evidence rows. The rehearsal also checked that the helper refused a populated target and a dump with a flipped byte before writing target data. It used a same-drive local backup. Off-host recovery and production recovery objectives require separate measurement.
