# Project memory and optional RSO setup

**Relay is designed to work best with RSO installed.** Relay keeps project notes, assignments, handoffs, draft reviews and their revision history. RSO adds searchable evidence from indexed local project files. Relay runs without RSO.

## Try it privately

On Windows, preview.cmd opens a persistent local copy under %LOCALAPPDATA%\Kinestrand\RelayReviewProjects. On first launch it checks the configured data folder, then the program folder and adjacent Kinestrand Agent Chat or Kinestrand Relay directories. If there isn't one clear source, use preview.cmd --source "PATH_TO_OLD_DATA_FOLDER". The copy includes chat and attachments. It doesn't follow later changes or index the original project files. Keep the copy private. The preview uses its own RSO ledger.

Use preview.cmd --demo for Red Wick and Blue Bay in RelayReview01. With RSO available, this mode indexes only the two sample folders. See the README for normal upgrades.

The optional starter.zip contains five linked notes, a daily walkthrough, a source review skill and 110 prompt combinations. Open the extracted Markdown files in a text editor to search them. Import the five vault files through Notes to try your own project.

Select Memory next to Chat and Work inbox. Choose a project in the existing project list.

- Handoffs records what changed, decisions, unanswered questions and the next action. Attach a work item and select source notes. Continue handoff creates a linked entry and keeps the original.
- Notes uses Relay's existing project knowledge. New notes follow the project's access setting. Approved revisions retain the old note and point to its replacement.
- Map searches current notes, counts unlinked notes and repeated passages, and follows links written as [[Note title]]. A title must identify one current note. Propose revision opens a draft.
- Runs creates local drafts or assigns ordered turns to connected agents. Each run lists its source versions, room, method, work item and review state.
- Review compares a proposed revision with its original. The owner can approve or reject it. Changed sources block approval. Proposals expire after seven days. A new revision flags affected handoffs and drafts. Revise one draft to leave other work alone.
- Evidence searches a selected linked project folder through the local RSO CLI. The local owner must link the canonical registered folder directly. Search excludes shared and parent projects. Expand Evidence receipt under a passage to see only its claims and named validations. Select Prepare cited draft to copy a passage, line range, revision and packet reference into an editable proposal. The passage becomes visible to project readers when you submit the draft. Check it before sharing. A matching revision alone does not validate a claim.
- Recheck citations shows saved work, affected dependencies and the current location of a moved passage. An unrelated file edit leaves a matching passage intact, but approval still requires the original revision. Search again before submitting a replacement. The submission reference lasts one hour. Saved receipts persist in the linked local RSO ledger and bind a body checksum to its citations and approved source notes. Relay follows source note IDs for work created by local recipes and other clients without granting them RSO access.

## Install RSO if needed

Relay is designed to work best with RSO installed. RSO is optional. The local owner window detects compatible installations. This build includes the 0.12.0 offline package. When an earlier RSO is already installed under Relay's optional folder, local startup checks the archive and upgrades it automatically. The installer backs up replaced program files. The first open of a previous ledger saves a separate SQLite backup. Keep both backups private. Standalone installations and source checkouts outside that folder stay under their own update process. Absent or disabled installations stay off.

1. Use Python 3.11 or newer and Git for RSO. Relay alone needs Python 3.10 or newer.
2. Run setup-rso.cmd on Windows or python3 setup_rso.py on macOS or Linux. The setup checks the bundled archive and prerequisites. Enter y to install in the optional folder beside Relay. It does not change the system PATH, download packages or install an MCP runtime. To check the package without installing, run python setup_rso.py --check.
3. In the local owner window, choose Memory > Evidence > Update index and confirm the displayed project folder. The equivalent CLI command can also index a project. For example, from the Relay directory on Windows run the command below with the actual bounded project path.

```powershell
.\optional\bin\rso-context.cmd use --agent owner --path "D:\Projects\Example"
```

4. Make sure the intended folder is linked first in Relay. Use python server.py --owner-window for a local owner session. This starts the normal hub, so choose a separate data directory and port when testing alongside another instance. Open Memory, then Evidence.

For an existing CLI, use rso-context in place of the bundled command. Set KINESTRAND_RELAY_RSO=off in the hub environment to disable the integration. A normal search can record a query in the local RSO ledger. Relay does not index general chat history. The default hub does not automatically index arbitrary projects.

## Agents and permissions

The local MCP bridge adds resume_project, save_handoff and submit_draft. Each uses the window's assigned project. A fresh process can resume from another agent's saved work. Use project note IDs in sources, the assignment ID in task and the previous record ID in parent. To propose a replacement, include the original ID in both replace and sources. On read_messages, latest_memory_id reports new memory entries. The recent view includes eight records, up to twenty active assignments and relevant notes. Use read_project_notes for older notes.

In the owner window, Memory > Review sets access for other clients in that project. Writer preserves Relay's previous publishing behavior. Draft only routes direct knowledge writes into review and permits handoffs. Read only blocks new handoffs and knowledge changes. Owner review uses a per-launch local window credential. A display name grants no extra access. Project access applies to memory and knowledge, not messages, assignments or filesystem permissions. Anyone already authorized to use this shared hub can read project notes. The hub remains shared. These permissions control memory writes. They do not protect confidential files or restrict independent programs running as the same operating-system user.

## Scope of this build

The hosted app retains the existing knowledge panel. Use the local owner window for project files and review permissions. The new tables are additive. Old Relay builds ignore their policies, so keep protected projects on this build when evaluating permissions.

## Use individual agent profiles

1. In the owner window open Memory > Review > Individual agent profiles. Enter the name used by the local MCP client and choose its role. Creating a profile sets clients without a profile to read only in this project. A new profile with the same name replaces the previous one.
2. Add the displayed --profile argument to that client's existing mcp_server.py command. Use the matching --project and --agent values. The file contains a local credential. Keep it private. Revoking it invalidates the credential in the hub. Revoked files remain on disk. To use the project default again, revoke every individual profile, then choose the default.
3. In Runs, pick New run. Select a room and Connected agents. Add speakers in order. Select the specific notes each speaker may use. Check the brief and context before starting. This records a job in Relay. The client must call claim_run to take it. Relay does not launch the client. The bridge reports run_revision on the active project. A change wakes the next wait so a worker can check for its turn.

An agent has ten minutes to return a turn with finish_run. It may extend the window with renew_run. A replacement worker using the same valid profile can reclaim an expired turn. A claim returns only the job, selected passages and earlier turns. The final turn creates a draft for review. Retrying the same final response with the same claim returns its existing result. Wrong-project profiles, obsolete claims and changed inputs are refused. A local-only tag written as [local-only] blocks sending a selected source to a connected run. Treat this as a routing control. An agent with access to ordinary project knowledge can still read that note separately.

## Work with drafts

Choose a local method to make text without an AI service. Local templates use the selected notes and their titles. The brief records intent. Lesson finder uses the brief as a search query. A template does not interpret arbitrary instructions.

- Try Business, Voice and Product for a welcome. Select Three posts with three distinct facts for a series. Weekly posts labels drafts by weekday and sends nothing.
- For six product listings, select a note containing Products: Cove, Elm, Fern, Hill, Moss, Willow. The draft asks once about material. Approve a note titled Material, then run the listings with both notes. Unconfirmed material is omitted.
- Join page and Report offer an offline HTML preview and export. Matching game pairs note titles with their text. Continuity lists explicit links. Read aloud requires an English voice marked local by the browser.
- Under a run record, Export source pack prepares Markdown for manual transfer to a notebook service. Nothing uploads automatically. To bring results back use Notes > Import, export and recovery. Text and Markdown imports create drafts. Each file must fit 8000 characters, and the combined request must fit 16 MB.
- A changed source flags the runs and drafts that used it. Refresh this draft opens an editable proposal for one local output. If the same passage was changed by a person, Relay refuses an ambiguous replacement. Use Revise draft to resolve it by hand. Revision history stays under Review history.
- Map > Weekly review and archive lists explicit links, repeated passages, conflicting key-value lines, ambiguous titles, missing links and notes older than a week. Age is a review prompt. Archiving requires a preview. Incoming links must be revised first. Restore a note in the same panel.
- Evidence > Recheck citations compares the saved hashes with files in the original folder. A missing or changed file blocks approval of its cited draft. This check does not establish that an edited claim is true.

## Recover a project

Save snapshot under Notes. The JSON file contains project notes, archived entries, assignments, handoffs, draft receipts and run history. Keep it private. It excludes profiles, credentials issued by Relay, chat, uploads, external files and the RSO ledger. The checksum detects changed content but does not identify who made a file. Restore only your own trusted snapshots. Compare snapshot displays earlier handoffs without replacing live data.

From the extracted review folder, restore into a new directory.

```powershell
python relay_vault.py "D:\Backups\my-project.json" "D:\Recovered\Relay-copy"
$env:KINESTRAND_RELAY_DATA_DIR = "D:\Recovered\Relay-copy"
python server.py --port 8876 --owner-window
```

The recovery command checks the snapshot, refuses an existing destination, checks database integrity and compares the restored data. Memory writes for other clients start read only. Link the original project folder again for RSO. Reissue client profiles before resuming connected jobs.

## Limits of this review

The room selector organizes work by subject. It does not provide a live voice conference, automatic provider selection or media rendering. Notebook exchange is manual. There is no paid dispatch, pricing catalog, client-facing portal, automatic publication, hosted community or separate subfolder access system. The credential and instruction filter catches specific patterns and cannot promise to detect every sensitive phrase. Model output still requires review. The local zero-dollar check covers Relay dispatch only. Connected clients retain their own permissions and costs.

## Track an approved project folder

Open the local hub with python server.py --owner-window. In Memory > Evidence select the linked folder. Update its index manually or enable automatic updates for that folder. Relay checks enabled folders while the local owner hub runs, including after restart. Moving the hub or replacing a folder requires fresh approval. New imports start with automatic updates off.

Use Review to inspect conflicting fields, for example two different prices under the same product heading. Give a reason to choose a value, defer a decision, or describe the scope in which both values apply. Decisions don't rewrite files. A revised source requires a fresh decision. Free-form contradictions may go undetected.

Runs shows changes and affected work. Handoffs can resume an earlier evidence search and report changed references. A saved draft remains visible to project readers. Removing a folder stops further lookups and does not redact text that was already shared.

For offline transfer, save the Relay snapshot and back up the hub data and source files separately. Use RSO's export-project and restore-project commands for project evidence history. See the bundled RSO MANUAL.md for the checksum and recovery procedure. A restored validation record is historical evidence. Check it again before relying on it in a different folder.
