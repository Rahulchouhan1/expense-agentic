# Employee claim screen

With FastAPI running and the database migration applied, open http://127.0.0.1:8000/. Attach a synthetic receipt and describe the expense in a message, for example “Raise a travel expense for INR 1850.”

The browser uploads the file to POST /receipts and starts the draft through POST /claims/drafts. Follow-up messages go to POST /claims/drafts/{draft_id}/messages. The browser restores the saved conversation in the same tab after refresh. Extracted page details remain available in a restored draft. The browser preview uses the local file selected in the current page.

Use Enter details manually to access the existing amount-check form. A matching amount puts the conversational draft into the ready-for-policy stage.

After the amount matches, select the real expense type and active branch,
confirm the receipt date, and choose **Check policy**. The policy panel uses
the read-only MCP catalog and lookup. The first rule checks whether a vendor
is required. This review does not submit the claim or persist policy findings.
