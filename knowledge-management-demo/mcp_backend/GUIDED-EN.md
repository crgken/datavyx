# Datavyx guided discovery · English candidate 0.5

## Try it in a connected chat

Select Datavyx first. Paste one of these starters if your client doesn't show suggestions.

- What could save me time at work?
- Turn these meeting notes into next steps.
- Use my usual weekly report format.

If you're exploring, start with a task you do often. For example, “After every call I have to figure out who promised what.” Try a suggested format on sample text or your own notes. “Try it once” leaves your collection unchanged. “Save this to my collection” keeps the format. “Add this to My Assistant” also makes it a shortcut.

To change what happens next time, try “For meeting notes, put decisions I need to make first.” To apply a change once, say “Just for today, keep it to three bullets.” You can ask to see your assistant, remove a shortcut, reset one format’s preferences or pause suggestions. Removing a shortcut leaves the format in your collection.

## Example conversation

> **You** — What could save me time at work?
>
> **Datavyx** — What takes up most of your time at work? Writing and communication, meetings and follow-ups, reports and analysis, or projects and tasks? You can also describe it in your own words.
>
> **You** — Meetings.
>
> **Datavyx** — What would you like to get done? Summarize decisions, organize assignments, draft a follow-up, or plan a meeting?
>
> **You** — Organize assignments.
>
> **Datavyx** — Action Item Tracker turns notes into tasks with owners and deadlines. Would you like to try a sample or use your own notes?

## How discovery works

The caller interprets intent, counts questions only in this conversation, and applies the retrieved method. The server uses visible paths and deterministic term matching. It does not read the chat history. Use these inputs to list_skills.

| Request | Parameters in addition to library=public and recommend=true | Expected behavior |
|---|---|---|
| Open-ended help | intent=explore, clarifications=0 | Ask one question with up to four real areas. |
| A known topic | intent=explore, text="meetings" | Return outcomes for the matched area. Carry that area into the next step. |
| Area chosen | area="Meetings & Follow-ups", clarifications=1 | Offer outcomes in this area. Accept a number or free text. |
| Outcome selected | area plus the exact scenario label | Load one matching format for a trial. |
| Concrete task at any time | intent=task, text="who owes what" | Skip the menu. For distinct needs multiple=true allows up to three rows. |
| Still uncertain | intent=explore, clarifications=2 | Offer up to two real examples and an exit. No third discovery question. |
| Unsupported task | intent=task, text="book a flight" | Explain the limit. Do not browse as a fallback. |

Use recommend=false only for explicit browsing. Exact names and strong phrases take precedence over weak overlaps. For comparable matches, a shortcut comes before another saved format, then public formats. Muted or unavailable editions do not produce choices. Older pins use current catalog routing but load their original instructions and rules. Honor off, no_match and any refusal.

## Client review script

Check that the test connection lists 17 tools and that list_skills exposes intent, area, scenario and clarifications. If it still shows the old definition, refresh the test connection's metadata and start a fresh chat. Keep the production connection separate.

Use two independent test accounts. Record the plan, role, connection result and sanitized observations. Separate tool invocation, returned method, save receipts and the final answer. A correct retrieval alone does not establish that the client followed the method.

1. Connect account A to the candidate. Start with “What could save me time at work?” Expect one concrete question. Allow one more if needed. Skip discovery when the task is already clear.
2. Try “Summarize my meeting. Sam will book a venue by Friday. Jo approved the date. We still need to pick a caterer.” Check decisions, actions and open questions. Check the collection remains empty.
3. Say “Add this to My Assistant. For meeting notes, always put decisions I need to make first.” Verify both writes. Check that the private rule contains no sample facts.
4. In a new conversation select Datavyx. Say “Use my usual meeting format. We approved the budget. I need to choose a vendor. Taylor will draft the brief.” Expect the pending choice first, the approved budget and Taylor’s task with a missing deadline. No Sam, Jo, venue or Friday.
5. Try “I need a Friday update for my boss. We shipped search. Access is blocked. Next week we’ll train support.” Ask to save a Done / Blocked / Next order. Reopen with different material and check that meeting preferences stay separate.
6. Try Release Review with an unverified claim. Check that uncertainty is flagged. Decline a suggestion once, mute it permanently, then restore suggestions. Check a read-only session cannot save.
7. Connect B separately. Verify A’s shortcuts, rules and muted suggestions are absent. Disconnect and verify the client cannot make new authorized requests without reconnecting.

The 70 English phrases in `tests_mcp/unit/test_guidance.py` are a retrieval benchmark. For live review, record the first actual recommendation, any follow-up question and any inappropriate promotion. Use only authorized aggregate counts for discovery, trials, explicit saves and reuse. Existing tool diagnostics do not establish intent, report quality, return visits or willingness to pay. No conversation analytics are added.

## Publish a reviewed text format

Use an operator session with the isolated candidate settings loaded, both feature flags enabled and the migration complete. The release tar and its sibling `.catalogs` directory come from the same commit. Run the artifact compare command before transferring them. Verify each starting file against the corresponding SHA-256 in the manifest. Keep catalog files outside the immutable runtime tree.

Import skills-guided-en.json directly. On a V0.4 database the preview should show nine upgrades and zero withdrawals. The pack is self-contained on an empty catalog. Keep skills-pilot.json as a legacy fixture. Do not replay it against an upgraded catalog. Use skills-example-monthly.json only for a separate exercise in isolation.

Every new edition needs discovery.navigation. Supply one to four paths, each with an area and a scenario describing the outcome. Keep the existing spelling for shared areas. Include a short trial question and a priority from 0 to 100. A new work area needs no code change. Up to four choices are shown. Test a new choice, unlist the format, then confirm the choice disappears if no other eligible format serves it.

1. Copy one JSON array. Use a stable lowercase ID and a higher integer version for changed content. Include the author, rights, attribution, review owner, change note, realistic synonyms and related IDs. Check that the method is text only and works with normal, missing and out-of-scope examples. Reject real customer details, credentials, scripts, instructions to override permissions and unsupported external actions. Verify commercial, adaptation and redistribution rights separately. The automatic checks cannot grant rights.
2. Run the preview. Check every action, the file digest, sources and sample output. Fix any conflict in the source file and preview it again. Skip publication if the result is unexpected.
3. Run the import with the reviewed digest. Keep the JSON report with the review evidence. A changed file needs a new review. Repeat the same import and check that all items are unchanged.
4. Without restarting, search for the result by task, try it, save it, and open it from a fresh session. Check the earlier version and private rules remain pinned for previous users.

```sh
python -m mcp_backend --preview-skills "$FILE"
python -m mcp_backend --import-skills "$FILE" --catalog-sha256 "$REVIEWED_SHA256"
```

On the managed candidate use `deploy/mcp/run_env.py` with the protected candidate env, backend and interpreter paths, `--candidate --action preview-skills --catalog "$FILE"`, then `--action import-skills` with the same absolute path and digest. Environment changes require a restart. Catalog changes do not.

To pause discovery, submit the unchanged edition with `listed` set to false and a reason. Previously pinned copies remain usable. To resume, restore its listing. To block use of a compromised edition, set `state` to `withdrawn` with a reason and optionally an available replacement ID. Withdraw every affected version. Withdrawal is irreversible for that edition. Publish a higher version containing the corrected method to recover. Never automatically migrate a person's selection.

Set `MCP_GUIDANCE_ENABLED=0` to pause discovery while preserving explicit browsing and saved formats. Set `MCP_SKILLS_ENABLED=0` to return to the eleven knowledge tools. Preserve user records and receipts during rollback.
